"""The layout: where a persistent store keeps a model's cells, and nothing else.

`PersistentStore` is the engine: the file and its log, the commits, the definitions, the transactions, and the order in which a
write is checked, applied and recalculated. Everything about *how the cells sit on disk* is behind this interface, so that a
different arrangement (a columnar file, a sparse-array engine such as TileDB, Parquet segments) is a new `Layout` and not a
rewrite. What a layout holds, for each model:

    entered cells      the current entered value of each cell (a value, nil, or a formula as `{"formula": ...}`)
    history            every value ever entered, append-only, with its commit and source
    calculated cells   the current calculated value of each formula cell, and its state
    dependency edges   which cell (or check run) reads which cell
    check runs         the current result of each check run

and it answers the engine's questions about them in terms of the model's own names: a cell is a `Key`, `(item, labels in the
item's dimension order)`. How a layout stores the labels (as text, as small integers through a dictionary, as array coordinates)
is its own business, and so is the order its cells come back in: stable, and the same for the cursor it hands out (see `Store`).

What the engine promises a layout
    * One writer at a time, and it calls `begin()` when a write transaction starts, then `release()` after the transaction
      committed or `abort()` after it was rolled back. A layout that keeps its data in the store's SQLite file (the one given to
      every call as `tx`) needs nothing more: its writes are part of the engine's transaction. A layout that keeps data
      elsewhere stages its writes (they are not visible to readers), makes them visible in `release()`, and throws them away
      in `abort()`; `recover()` is its chance, when a store is opened for writing, to drop whatever a crash left past the
      last commit the store knows (the log is replayed after it).
    * Reads get `tx`, an open read transaction on the store file, so a layout that lives in that file reads a consistent
      snapshot; one that does not may ignore it. A read names its model by the definition's `version` and nothing else, so a
      cold read never has to build the model.
    * A model's definition is fixed while its cells exist: importing a model again replaces it (`drop_model`, then
      `create_model`). `Definition.version` is unique and never reused, so a layout may key everything by it.

What a layout promises the engine
    * Nothing is held whole: it takes and gives cells in chunks, so memory is a chunk.
    * A cell written twice in one write: the last row counts; a cell written in a later commit keeps its earlier values as history.

Conventions a layout follows
    * A read gets only the definition `version`, never the model: whatever reads need (the order of the dimensions and items, which
      dimensions an item has, how many labels each dimension has) is kept by the layout when `create_model` is called.
    * A stored value is JSON text. An entered formula is the JSON text of an object, `{"formula": ...}`; any other value is a JSON
      scalar, or nothing (SQL NULL) for nil. The engine and `calc` tell a formula from a value by that.
    * A check run is named by `(check_id, run_key)`. `run_key` is the compact JSON of the run's coordinates as a list of
      `[dimension, label]` pairs, and `Dirty.runs` hands each back as `(check_id, {dimension: label})`.
    * The order cells come back in is the layout's own: two layouts may order the same cells differently (compare them as sets).
    * Rows arrive from the calculation in no defined order (it works in sets): a layout that gives ids or positions to new cells
      does it in an order of its own that does not depend on that, so that the same writes give the same order in every process.

The order of a write, as the engine drives a layout: `begin()`; `state()` and, for a write that recalculates, `begin_write()` on it;
`put(..., track=True)` for each chunk; `dirty()` (once per `begin_write()`), then `apply()` for each chunk the calculation returns;
then the engine commits its own transaction and calls `release()`. Importing a model is `create_model`, `put(..., track=False)`,
`calc.load` (which uses `begin_load` and its marks, and `apply`), `finish_model`. `release()` is called after the engine's COMMIT
and must not raise: there is nothing left to roll back by then, so a layout that can fail there must make the failure harmless
(mark itself for `recover()`) rather than raise.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Collection, Iterable, Mapping
from typing import Any, NamedTuple

from ..calc import CellWrites, Definition, Key, RunWrites, StateReader


class Entry(NamedTuple):
    """One entered value to store: its cell, the value as JSON text (None for nil), its source as JSON text, and its commit."""

    key: Key
    value: str | None
    source: str | None
    commit: int


class LayoutState(StateReader, ABC):
    """A layout's view of one model while the engine writes or calculates: what `calc` asks questions of (`calc.StateReader`: the
    entered and calculated values, the dirty set, the check runs and the helpers `calc.load` uses) and where the engine puts what it
    decided (`begin_write`, `put`, `apply`)."""

    @abstractmethod
    def begin_write(self) -> None:
        """A write that will recalculate starts: start noting the cells it changes."""

    @abstractmethod
    def put(self, entries: Iterable[Entry], track: bool) -> int:
        """Store entered values: each goes into the history and becomes the cell's current value unless a later commit's is already
        there. With `track` the cells are noted as changed (and those that hold a formula of their own, before or now, as such), for
        the recalculation that follows. Returns how many of the cells are new (had no value): meaningful only with `track`. With
        `track` a call holds each cell once (the engine sends one row per cell in a chunk); an import (without it) may repeat a cell,
        and the row of its highest commit counts (the later of two in one commit)."""

    @abstractmethod
    def clear(self, keys: Iterable[Key], track: bool) -> int:
        """Remove the current entered value of each cell (a cell that has none is left alone): the cell is then not entered, as if its
        value had never been given, and what it was before stays in its history. With `track` the cells that had a value are noted as
        changed (and those that held a formula of their own as such), for the recalculation that follows. Returns how many cells had a
        value. Keys are distinct; a cell the layout has never seen is just a cell with no value."""

    @abstractmethod
    def apply(self, w: CellWrites | RunWrites) -> None:
        """Store what the calculation returned for a chunk: calculated values, check results, dependency edges."""


class Layout(ABC):
    """The arrangement of a store's cells. See the module's text for what each side promises."""

    name: str                     # written into the store file, so a file is opened by the layout that made it
    tables: frozenset[str] = frozenset()   # the tables a layout keeps in the store's SQLite file (checked when a file is opened)

    # -- lifecycle --
    @abstractmethod
    def create(self, tx: Any) -> None:
        """Make whatever the layout needs in a new store file (idempotent), inside the engine's transaction."""

    def begin(self) -> None:
        """A write transaction starts."""

    def release(self) -> None:
        """The write transaction committed."""

    def abort(self) -> None:
        """The write transaction was rolled back: forget anything the layout kept in memory for it."""

    def recover(self, tx: Any, committed: Mapping[str, int]) -> None:
        """A store is opened for writing (every time, with or without a log). `committed` maps each model name to the commit its
        stored state is current as of. A layout that keeps data outside the store file drops what is past it, and anything of a model
        the store does not know (an import that never committed)."""

    # -- a model's life --
    @abstractmethod
    def create_model(self, tx: Any, d: Definition) -> None:
        """Make room for a model's cells (its definition is in the file already)."""

    @abstractmethod
    def finish_model(self, tx: Any, d: Definition, index_dimensions: Collection[str] | None) -> None:
        """A model has just been loaded: build what is best built after the bulk (indexes, statistics). `index_dimensions` names the
        dimensions to make quick to filter on (default: all)."""

    @abstractmethod
    def drop_model(self, tx: Any, version: int) -> None:
        """Remove everything of the model whose definition had this version."""

    @abstractmethod
    def state(self, tx: Any, d: Definition) -> LayoutState:
        """The writer's view of a model (`tx` is the engine's write transaction)."""

    @abstractmethod
    def cell_count(self, tx: Any, version: int) -> int:
        """How many cells have an entered value."""

    # -- reading --
    @abstractmethod
    def read_cells(self, tx: Any, version: int, items: Collection[str], where: Mapping[str, list[str]], after: Key | None,
                   limit: int | None) -> list[dict[str, Any]]:
        """The cells of `items`, entered and calculated, each as `{item, coords, v}` (plus `nil`, `err`), item by item (in the order of
        the sorted item names), and within an item in the layout's own stable order. `where` keeps the cells whose coordinates have
        one of the labels given for each dimension named (a cell with no such dimension is left out). Each cell's `coords` list the item's
        dimensions in the item's own order (the paging cursor is built from them). `after` is the key of the last cell of the page before
        (the layout's order continues from it), `limit` the page size. `after` must name a cell the layout holds, entered or calculated,
        of that item: anything else (no such item, the wrong number of labels, no cell there) is not a cursor, and raises `ValueError`
        before anything is filtered."""

    @abstractmethod
    def history(self, tx: Any, version: int, key: Key) -> list[tuple[int, str | None, str | None]]:
        """Every value entered for a cell, oldest first: (commit, value as JSON text, source as JSON text)."""

    @abstractmethod
    def entered_commit(self, tx: Any, version: int, key: Key) -> int | None:
        """The commit of a cell's current entered value, or None when it has none (never entered, or cleared: its history stays)."""

    @abstractmethod
    def cleared(self, tx: Any, version: int) -> list[Key]:
        """The cells that have history but no current entered value (they were cleared). Normally none or few."""

    @abstractmethod
    def current(self, tx: Any, version: int, key: Key) -> dict[str, Any]:
        """The current value of one cell, entered or calculated: `{"v": ...}` and `nil` or `err` when they apply."""

    @abstractmethod
    def calc_state(self, tx: Any, version: int, key: Key) -> tuple[str, str | None, str | None] | None:
        """The calculated row of a cell: (state, value as JSON text, error text), or None."""

    @abstractmethod
    def entries(self, tx: Any, version: int, commit: int | None) -> list[tuple[Key, str | None, str | None]]:
        """The latest entered value of each cell, or the cells entered in one commit: (key, value, source) as JSON text."""

    @abstractmethod
    def check_failures(self, tx: Any, version: int) -> list[tuple[str, str, str | None, str | None]]:
        """The failing check runs: (check id, run key as JSON text, why, cells as JSON text)."""
