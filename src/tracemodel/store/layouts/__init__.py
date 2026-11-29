"""Where a persistent store keeps its cells: the `Layout` interface, and the layouts that implement it.

`base.py` is the interface (`Layout`, `LayoutState`, `Entry`) and what the engine and a layout promise each other. `registry.py` finds
layouts by name. Each layout is a folder of its own beside them (`sqlite/` ships; see `README.md` for how to add one).
"""

from .base import Entry, Layout, LayoutState
from .registry import BUILTIN, GROUP, LayoutNotInstalled, create, describe, load, names

__all__ = ["BUILTIN", "GROUP", "Entry", "Layout", "LayoutNotInstalled", "LayoutState", "create", "describe", "load", "names"]
