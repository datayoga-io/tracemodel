"""The state reader: the small read interface that `ops.state` and `diff.diff` ask of a model.

Both `Model` (built in memory) and the store's read-only view of a commit (`tracemodel.store.repo.StoreView`) implement it,
so what an op's target is now, and what differs between two states, are worked out by one piece of code whichever holds
the data. It is what a definition and its entered and calculated values look like to a reader, and nothing more.

The definition is three mappings of the library's own objects. A value is asked for by its item and labels (in the item's
dimension order) and comes back as plain data, in the shape of an op's `new` (`{"value": ..., "source": ...}` or a cell
formula), or None when nothing is entered there.

`changed_cells` is the one optional part: a state that can say which cells may differ from another's, from its rows
rather than its cells, returns them, and `diff` reads only those. A state that cannot returns None and `diff` compares
every cell, as it always did.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from .dimensions import Dimension
    from .model import Check, Item

__all__ = ["Changed", "StateReader"]

Labels = tuple[str, ...]
Cell = tuple[tuple[str, str], ...]  # a cell as (dimension, label) pairs, in its item's dimension order


@dataclass(frozen=True)
class Changed:
    """The cells that may differ between two states, as `(item, labels)`: a superset of the cells whose entered value
    differs (`entered`) and of those whose calculated value may (`calculated`: includes every entered one)."""

    entered: list[tuple[str, Labels]] = field(default_factory=list)
    calculated: list[tuple[str, Labels]] = field(default_factory=list)


@runtime_checkable
class StateReader(Protocol):
    """What `ops.state` and `diff.diff` read from a model."""

    dimensions: Mapping[str, Dimension]
    items: Mapping[str, Item]
    checks: Mapping[str, Check]

    def entered_data(self, item: str, labels: Labels) -> dict[str, Any] | None:
        """The value entered for a cell as plain data (an op's `new`), None when there is none."""

    def entered_keys(self) -> Iterable[tuple[str, Labels]]:
        """Every cell with an entered value, as `(item, labels)`."""

    def calculated_value(self, item: str, cell: Cell) -> Any:
        """The value a formula calculates for a cell, None when the cell is not calculated or cannot be."""

    def calculated_labels(self, item: str) -> Iterable[Cell]:
        """Every cell of `item` that a formula calculates."""

    def precedents(self, line_item: str, deep: bool = False, **coords: str) -> list[Any]:
        """The cells a cell's formula can read (see `Model.precedents`)."""

    def changed_cells(self, other: StateReader) -> Changed | None:
        """The cells that may differ from `other`'s, or None when this state cannot tell without comparing them all."""
